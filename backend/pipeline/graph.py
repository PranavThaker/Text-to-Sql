from langgraph.graph import StateGraph,START,END
from typing import TypedDict
from pipeline.prompts import SYSTEM_PROMPT
from dotenv import load_dotenv
from retrieval.vector_store import retrieve_context
from pipeline.validator import validator_sql
from pipeline.executor import execute_query
from pipeline.llm_utils import get_llm, parse_sql_response
import logging
import os
load_dotenv()

logger = logging.getLogger(__name__)
MAX_RETRIES = int(os.getenv('MAX_RETRIES', '2'))   # retries AFTER the first attempt

# Shared state structure
class pipelineState(TypedDict):
    question:str
    retrieved_context:dict
    generated_sql:str
    execution_result:dict
    retry_count:int
    last_error:str
    generation_error:str
    retries_exhausted:bool

def generate_sql_node(state:pipelineState):

    question = state['question']
    last_error = state.get('last_error', '')
    previous_sql = state.get('generated_sql', '')

    llm = get_llm(600)

    # Schema docs (all tables) + the most similar example queries
    retrieved_context = retrieve_context(question)
    schema_context = "\n\n".join(retrieved_context["schema"])
    example_queries = "\n\n".join(retrieved_context["examples"])

    system_prompt = SYSTEM_PROMPT.format(
        schema_context = schema_context,
        example_queries = example_queries
    )

    # On a retry, show the model its previous SQL and the exact error.
    if last_error:
        system_prompt += f"""

        Previous attempt failed.

        Previous SQL:
        {previous_sql}

        Error:
        {last_error}

        Generate a corrected SQL query.

        IMPORTANT:
        - Do not repeat the previous SQL.
        - Use only tables and columns from the provided schema.
        - The corrected SQL must directly answer the original question.
        - Do not use placeholder SQL such as SELECT 1.
        - Re-check all JOIN, GROUP BY, and aggregate logic.
        """

    response = llm.invoke([
        {'role': 'system', 'content': system_prompt},
        {'role': 'user', 'content': question},
    ])

    # Malformed model output must trigger a retry, not crash the whole run.
    try:
        sql_response = parse_sql_response(response.content)
    except Exception as e:
        logger.warning("Could not parse model output: %s", e)
        return {
            "retrieved_context": retrieved_context,
            "generated_sql": "",
            "generation_error": f"Your last reply was not valid JSON with sql/explanation/confidence ({e}). Reply with ONLY the JSON object.",
        }

    return {
        "retrieved_context": retrieved_context,
        "generated_sql": sql_response.sql,
        "generation_error": "",
    }
     
def validate_node(state:pipelineState):
    
    # Takes generated sql 
    sql = state['generated_sql']
    
    # Verifies the SQL
    is_valid,reason = validator_sql(sql)

    if is_valid:
        # Verification Successful
        return{
            "execution_result":{
                "valid":True,
                "reason":reason
            }
        }
    # Verification Failed
    return{
        "execution_result":{
            "valid":False,
            "error":reason
        }
    }
    
def execute_node(state:pipelineState):
    # Takes the generated query
    sql = state['generated_sql']
    
    # Executes the generated query
    output = execute_query(sql)
    
    return {
        "execution_result":output
    }
    
def handle_error_node(state:pipelineState):

    execution_result = state['execution_result']
    retry_count = state.get('retry_count', 0)

    error_message = execution_result.get("error", execution_result.get('reason', 'unknown error'))

    # MAX_RETRIES = number of retries after the first attempt.
    exhausted = retry_count >= MAX_RETRIES

    return {
        'execution_result': {'success': False, 'error': error_message},
        'last_error': error_message,
        'retry_count': retry_count if exhausted else retry_count + 1,
        'retries_exhausted': exhausted,
    }
        
def summarize_node(state:pipelineState):
    execution_result = state['execution_result']
    rows = execution_result.get("rows", [])
    columns = execution_result.get("columns", [])

    if not rows:
        return {'execution_result': {**execution_result, 'summary': "The query ran successfully but returned no rows."}}

    shown = rows[:20]                      # keep the prompt small
    truncated_note = f"\n(Showing the first {len(shown)} of {len(rows)} rows.)" if len(rows) > len(shown) else ""

    prompt = f"""
    You are a data assistant. Answer the user's question using ONLY the data below.

    Question:
    {state['question']}

    Columns:
    {columns}

    Rows:
    {shown}{truncated_note}

    Rules:
    - Use only facts that appear in the rows. Do NOT invent categories, groupings or explanations.
    - Do NOT add a currency symbol; the data does not say which currency is used.
    - Be concise (1-3 sentences, or a short list if there are many rows).
    - Do not write SQL.
    """

    try:
        summary = get_llm(400).invoke(prompt).content
    except Exception as e:                 # a failed summary must not fail the query
        logger.warning("Summary failed: %s", e)
        summary = None

    return {'execution_result': {**execution_result, 'summary': summary}}
    
def validation_router(state:pipelineState):
    
    # Checks if the validation was successful or not 
    execution_result = state['execution_result']

    if execution_result.get('valid') is True:
        return 'execute'
    return "handle_error"

def execution_router(state:pipelineState):
    execution_result = state['execution_result']

    # Checks if execution is successful
    if execution_result.get('success') is True:
        return 'summarize'

    return 'handle_error'

def retry_router(state:pipelineState):

    if state.get('retries_exhausted'):
        return 'stop'
    return 'retry'
     

# Initialize Graph Object
workflow = StateGraph(pipelineState)

# Add Nodes
workflow.add_node('summarize_node',summarize_node)
workflow.add_node('generate_sql_node',generate_sql_node)
workflow.add_node('validate_node',validate_node)
workflow.add_node('execute_node',execute_node)
workflow.add_node('handle_error_node',handle_error_node)

# Add Edges
workflow.add_edge(START,"generate_sql_node")
workflow.add_edge("generate_sql_node","validate_node")

# Conditional edge handling for validation (Success/Failure)
workflow.add_conditional_edges(
    'validate_node',
    validation_router,
    {
        'execute':'execute_node',
        'handle_error':'handle_error_node'
    }
)

# Conditional edge handling for execution (Success/Failure)
workflow.add_conditional_edges(
    'execute_node',
    execution_router,
    {
        'summarize':'summarize_node',
        'handle_error':'handle_error_node'
    }
)

# Conditional edge handling for error (retry)
workflow.add_conditional_edges(
    'handle_error_node',
    retry_router,
    {
        'retry':'generate_sql_node',
        'stop':END
    }
)

workflow.add_edge('summarize_node',END)

# Compile Graph
app = workflow.compile()