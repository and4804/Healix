PY ?= python3
.PHONY: test eval demo serve healix clean
test:
	$(PY) -m unittest discover -s tests -t . -v
eval:
	$(PY) -m autoresolve evaluate --seeds 5 --out reports
demo:
	$(PY) -m autoresolve demo
serve:
	$(PY) -m autoresolve serve --port 8080 --allow-reset
clean:
	rm -f autoresolve.db autoresolve.db-wal autoresolve.db-shm
healix:
	HEALIX_BACKEND=mock HEALIX_DEV_INSECURE=1 $(PY) -m healix serve
