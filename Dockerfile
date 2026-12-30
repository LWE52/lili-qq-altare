FROM linyuchen/llbot:latest

COPY --from=python:3.12-slim /usr/local/bin/python3.12 /usr/local/bin/python3.12
COPY --from=python:3.12-slim /usr/local/lib/python3.12 /usr/local/lib/python3.12
COPY --from=python:3.12-slim /usr/local/lib/libpython3.12.so.1.0 /usr/local/lib/libpython3.12.so.1.0
RUN ln -sf /usr/local/bin/python3.12 /usr/local/bin/python3 \
 && LD_LIBRARY_PATH=/usr/local/lib python3 --version
ENV LD_LIBRARY_PATH=/usr/local/lib

COPY bridge.py persona.txt /opt/lili-bridge/
COPY entrypoint.sh /opt/lili-entrypoint.sh
RUN chmod +x /opt/lili-entrypoint.sh

ENV WEBUI_PORT=3080 \
    NTQQ_MODE=direct \
    ONEBOT_WS_HOST=127.0.0.1 \
    ONEBOT_WS_PORT=3001 \
    TZ=Asia/Shanghai

EXPOSE 3080
ENTRYPOINT ["/opt/lili-entrypoint.sh"]
