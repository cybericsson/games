# Pao De Kuai / Card Hub multiplayer server — cloud.run deployment
# Zero external dependencies (Python 3 standard library only).
FROM python:3.12-slim

WORKDIR /app

COPY run_fast_lan_server.py twentyfour_server.py *.html README.md ./
COPY .pdk_auth.json ./

# cloud.run injects $PORT; the server also reads PORT from the environment.
ENV PORT=8765
EXPOSE 8765

# Bind all interfaces; honor the platform-injected $PORT at runtime.
CMD ["sh", "-c", "python3 run_fast_lan_server.py --port ${PORT:-8765} --host 0.0.0.0"]