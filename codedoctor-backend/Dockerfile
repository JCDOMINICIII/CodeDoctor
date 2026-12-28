FROM python:3.13-slim

RUN apt-get update && apt-get install -y \
    openjdk-21-jdk \
    g++ \
    nodejs \
    npm \
    tini \
    && rm -rf /var/lib/apt/lists/*

# Runs TypeScript (see executor.py)
RUN npm install -g tsx@4.23.16

# Restricted account that runs user-submitted code (see executor.py)
RUN useradd --create-home --shell /usr/sbin/nologin coderunner

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# tini clears away finished programs that user code leaves behind
ENTRYPOINT ["/usr/bin/tini", "--"]

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "10000"]
