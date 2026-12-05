import os
import chromadb
from retrieval.schema_descriptions import schema_descriptions
from retrieval.example_queries import example_queries

# Index is stored on disk, next to the backend folder, so it survives restarts.
CHROMA_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "chroma_db")
COLLECTION_NAME = "my_collection"


def init_vector_store(embedding_function=None):
    chroma_client = chromadb.PersistentClient(path=CHROMA_PATH)

    kwargs = {"name": COLLECTION_NAME}
    if embedding_function is not None:          # only used by tests
        kwargs["embedding_function"] = embedding_function

    return chroma_client.get_or_create_collection(**kwargs)


def embed_schema(collection=None):
    collection = collection or init_vector_store()

    documents, metadatas, ids = [], [], []

    for table_name, table_info in schema_descriptions.items():
        columns = "\n".join(
            f"  - {column}: {column_description}"
            for column, column_description in table_info["columns"].items()
        )
        # NOTE: "Table:" with no space before the colon.
        documents.append(
            f"Table: {table_name}\n"
            f"Description: {table_info['description']}\n"
            f"Columns:\n{columns}"
        )
        ids.append(f"schema_{table_name}")
        metadatas.append({"type": "schema", "table": table_name})

    for index, example in enumerate(example_queries):
        documents.append(
            f"Question: {example['question'].strip()}\nSQL: {example['sql'].strip()}"
        )
        ids.append(f"example_{index}")
        metadatas.append({"type": "example_query"})

    # upsert (not add): running this twice no longer fails or duplicates.
    collection.upsert(documents=documents, ids=ids, metadatas=metadatas)
    print(f"Indexed {len(documents)} documents in ChromaDB.")


def retrieve_context(question: str, collection=None, example_k: int = 4):
    """Returns {"schema": [...all table docs...], "examples": [...top-k similar...]}."""
    collection = collection or init_vector_store()

    # The schema has only a few tables, so ALWAYS send all of them.
    schema_docs = collection.get(where={"type": "schema"})["documents"]

    # Similarity search is used only to pick helpful example queries.
    examples = collection.query(
        query_texts=[question],
        n_results=example_k,
        where={"type": "example_query"},
    )["documents"][0]

    return {"schema": schema_docs, "examples": examples}

def ensure_vector_store_ready():
    """Call once before a benchmark/API start. embed_schema() uses upsert, so
    re-running it is safe and also picks up any edits to the descriptions."""
    collection = init_vector_store()
    embed_schema(collection)
    return collection