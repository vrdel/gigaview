PYTHON ?= .uv-venv/bin/python

.PHONY: wheel-devel native-prepare clean clean-all

native-prepare:
	cargo build --release --locked --manifest-path native/gigaview-prepare/Cargo.toml
	install -m 755 native/gigaview-prepare/target/release/gigaview-prepare gigaview/bin/gigaview-prepare

wheel-devel:
	uv pip install --python $(PYTHON) build
	$(PYTHON) -m build --wheel

clean:
	rm -rf build dist .pytest_cache .mypy_cache
	find . -type d -name '__pycache__' -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete
	find . -maxdepth 1 -type d -name '*.egg-info' -prune -exec rm -rf {} +

clean-all: clean
	rm -rf .uv-venv .venv
