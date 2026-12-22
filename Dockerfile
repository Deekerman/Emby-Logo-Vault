# The script imports only the standard library, so there is nothing to install
# and no build stage: the image is a Python runtime plus one file.
FROM python:3.13-alpine

# Unbuffered, so docker logs show the startup banner immediately rather than
# holding it until the buffer fills.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    EMBY_LOGO_VAULT=/vault

# Runs unprivileged. 1000:1000 is the first user on most Linux desktops, so a
# bind mounted vault directory you own is writable without any chown.
RUN addgroup -g 1000 vault \
 && adduser -D -u 1000 -G vault vault \
 && mkdir -p /vault \
 && chown vault:vault /vault

WORKDIR /app
COPY --chown=vault:vault emby_logo_vault.py /app/emby_logo_vault.py
RUN chmod 755 /app/emby_logo_vault.py

USER vault
VOLUME ["/vault"]
EXPOSE 8077

# The interface answers on every interface inside the container; publish the
# port to the host to reach it.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8077/', timeout=4).status==200 else 1)"

ENTRYPOINT ["python", "/app/emby_logo_vault.py"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8077"]
