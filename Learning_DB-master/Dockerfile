FROM python:3.11

WORKDIR /app/Learning_DB-master

COPY Learning_DB-master/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY Learning_DB-master/ .
COPY DB/ /app/DB/
# Small shared cache contracts only; the database service needs no graph or encoder dependencies.
COPY run/services/sparky_protocol.py run/services/sparky_prompts.py /app/run/services/
ENV PYTHONPATH=/app

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
