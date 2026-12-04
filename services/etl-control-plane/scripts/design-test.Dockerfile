FROM etl-agent-aliyun-api:3.22.2
RUN pip install --no-cache-dir langgraph==0.6.7 langchain-core==0.3.76 langsmith==0.4.30 pydantic==2.11.5
