# Jarvis with its WhatsApp connection, as one small always-on program.
FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml settings.json ./
COPY jarvis ./jarvis
COPY prompts ./prompts
RUN pip install --no-cache-dir .
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "jarvis.whatsapp"]
CMD ["run"]
