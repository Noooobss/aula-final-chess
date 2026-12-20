# Servidor de xadrez do Aula Final: Python + python-chess + Stockfish 19 oficial.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
 && curl -sSL -o /tmp/sf.tar.gz https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-linux-x86-64-universal.tar.gz \
 && mkdir -p /opt/sf && tar -xzf /tmp/sf.tar.gz -C /opt/sf \
 && cp "$(find /opt/sf -type f -name 'stockfish*' -perm -u+x | head -1)" /usr/local/bin/stockfish \
 && chmod +x /usr/local/bin/stockfish && rm -rf /tmp/sf.tar.gz /opt/sf \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir chess==2.0.0
# o Hugging Face roda o contêiner com o usuário 1000
RUN useradd -m -u 1000 user
USER user
WORKDIR /home/user/app
COPY --chown=user server.py book.txt openings.txt ./
# padrão para máquinas pequenas (Render free: 512 MB, 0,1 CPU); o Render define PORT sozinho
ENV PORT=10000 STOCKFISH=/usr/local/bin/stockfish ENGINES=1 HASH=16
EXPOSE 10000
CMD ["python", "server.py"]
