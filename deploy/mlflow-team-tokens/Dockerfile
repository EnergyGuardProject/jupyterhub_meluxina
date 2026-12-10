# Image for the MLflow team tokens service.
# Build it from the jupyterhub_meluxina folder:
#   docker build --platform linux/amd64 -f deploy/mlflow-team-tokens/Dockerfile -t $IMAGE .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY deploy/mlflow-team-tokens/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mlflow_team_tokens.py .

# Run as an ordinary user, not root.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER 10001

EXPOSE 8000
CMD ["uvicorn", "mlflow_team_tokens:app", "--host", "0.0.0.0", "--port", "8000"]
