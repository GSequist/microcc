Call systems with curl through $ERP_URL. No key needed. Read a ticket: curl -s "$ERP_URL/tickets/<id>"

Keep everything you make inside your working folder; the rest is deleted after the run. Install Python libraries into a
venv there (python -m venv .venv && .venv/bin/pip install ...) and npm packages with a local npm install.
