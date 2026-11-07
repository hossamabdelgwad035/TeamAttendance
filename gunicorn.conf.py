"""Small threaded deployment; proxy trust is handled only by explicit ProxyFix."""
import os

worker_class = "gthread"
workers = 1
threads = 20
timeout = 120
bind = "0.0.0.0:" + os.environ.get("PORT", "8000")
# Avoid Gunicorn independently trusting forwarded schemes when ProxyFix is disabled.
forwarded_allow_ips = ""
secure_scheme_headers = {}
