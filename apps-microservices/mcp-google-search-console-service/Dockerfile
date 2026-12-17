FROM python:3.11-slim
WORKDIR /app

COPY apps-microservices/mcp-google-search-console-service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY apps-microservices/mcp-google-search-console-service/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

EXPOSE 8584

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["mcp-proxy", "--port", "8584", "--host", "0.0.0.0", "--pass-environment", "--allow-origin", "*", "--stateless", "--", "mcp-gsc"]
