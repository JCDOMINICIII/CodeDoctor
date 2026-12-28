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

# Restricted accounts that run user-submitted code (see executor.py).
# The numbers are unusual on purpose: Linux counts an account's programs
# across the whole machine, which is shared with other Render customers.
RUN useradd --uid 48701 --no-create-home --shell /usr/sbin/nologin coderunner1 \
    && useradd --uid 48702 --no-create-home --shell /usr/sbin/nologin coderunner2 \
    && prlimit --version

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# tini clears away finished programs that user code leaves behind
ENTRYPOINT ["/usr/bin/tini", "--"]

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "10000"]
