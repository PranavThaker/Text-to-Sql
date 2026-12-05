from retrieval.vector_store import retrieve_context   # was: from vector_store import ...

questions = [
    "How many products are in each category?",
    "Show me all orders placed by customers.",
    "Which products have the highest prices?",
    "How much money has each customer spent?",
    "Show me the products included in each order.",
]

for question in questions:
    print("\n" + "=" * 60)
    print("QUESTION:", question)
    print("=" * 60)

    results = retrieve_context(question)

    print(f"\n[SCHEMA: {len(results['schema'])} tables]")
    for doc in results["schema"]:
        print(doc, "\n")

    print(f"[EXAMPLES: {len(results['examples'])}]")
    for doc in results["examples"]:
        print(doc, "\n")