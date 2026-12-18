# TEST image: holds both the service and the fake MLflow.
# Build it from the jupyterhub_meluxina folder:
#   docker build -f tests/Dockerfile -t mlflow-team-tokens:test .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY tests/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mlflow_team_tokens.py tests/fake_mlflow.py ./

EXPOSE 8000
CMD ["uvicorn", "mlflow_team_tokens:app", "--host", "0.0.0.0", "--port", "8000"]
