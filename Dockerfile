FROM python:3.12-alpine
WORKDIR /app
ENV HOST=0.0.0.0 \
    PORT=8787 \
    PYTHONUNBUFFERED=1
COPY auto_relay.py /app/auto_relay.py
EXPOSE 8787
CMD ["python", "auto_relay.py"]
