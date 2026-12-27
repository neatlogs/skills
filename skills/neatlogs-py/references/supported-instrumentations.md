# Supported Instrumentations (`neatlogs-py`)

Pass these string values in the `instrumentations=[]` list to `neatlogs.init()`.

## LLM Providers

| Key | Library | Notes |
|---|---|---|
| `openai` | OpenAI (`OpenAI()` and `AzureOpenAI()`) | Tested end-to-end |
| `anthropic` | Anthropic | Tested |
| `google_genai` | Google Generative AI (`google.genai`) | Tested. Client must be created **after** `init()` — see [`troubleshooting.md`](troubleshooting.md) |
| `azure_ai_inference` | Azure AI Inference | Tested for direct Azure AI Inference calls |
| `litellm` | LiteLLM | Tested end-to-end with `gemini/*` message lists |
| `bedrock` | AWS Bedrock | Tested. `boto3>=1.42.11` |

## Agent Frameworks

| Key | Framework | Notes |
|---|---|---|
| `langchain` | LangChain (incl. LangGraph execution) | Tested end-to-end |
| `langgraph` | LangGraph — use `instrumentations=["langchain"]` | Tested via LangChain |
| `crewai` | CrewAI | Valid zero-touch path for a bare Crew; no provider key is needed. Prefer `wrap(crew)` for workflow metadata and use it for Flows / standalone Agents |

### CrewAI routing rule

The CrewAI hook patches `LLM.call` directly, independent of whether the model is OpenAI, Azure, Gemini, Anthropic, or local. Use `instrumentations=["crewai"]` alone for a bare Crew, or `neatlogs.wrap(crew)` as the preferred instance path. Do not pair CrewAI with a provider key based on the model string; that can double-fire the LLM span.

## Vector Databases

| Key | Library | Notes |
|---|---|---|
| `chromadb` | ChromaDB | Auto-instrumented |
| `pinecone` | Pinecone | Auto-instrumented |
| `qdrant` | Qdrant | Auto-instrumented |
| `weaviate` | Weaviate | Auto-instrumented |

> If you use LangChain retrievers wrapping these (very common for RAG apps), `instrumentations=["langchain"]` already captures the retrieval spans automatically — a dedicated vector-DB key is only needed when you call the DB client directly.

## Other

| Key | Library | Notes |
|---|---|---|
| `mcp` | Model Context Protocol | Tested |
