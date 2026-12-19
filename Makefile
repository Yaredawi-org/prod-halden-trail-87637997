.PHONY: check run

check:
	python3 -m py_compile src/app.py

run:
	python3 src/app.py
