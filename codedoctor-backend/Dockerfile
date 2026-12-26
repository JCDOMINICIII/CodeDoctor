FROM python:3.13-slim

RUN apt-get update && apt-get install -y \
    openjdk-21-jdk \
    g++ \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

# Restricted account that runs user-submitted code (see executor.py)
RUN useradd --create-home --shell /usr/sbin/nologin coderunner

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "10000"]
