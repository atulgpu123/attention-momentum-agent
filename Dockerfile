FROM python:3.12-slim
WORKDIR /app
COPY amagent ./amagent
COPY config ./config
RUN useradd -m agent && mkdir -p data && chown agent data
USER agent
ENV PYTHONUNBUFFERED=1
# docker run -d --restart=always -v $PWD/data:/app/data --env-file .env amagent [--live] run
ENTRYPOINT ["python", "-m", "amagent"]
CMD ["run"]
