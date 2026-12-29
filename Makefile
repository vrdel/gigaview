PYTHON ?= .uv-venv/bin/python

.PHONY: wheel-devel native-prepare pyinstaller-deps pyinstaller pyinstaller-onefile pyinstaller-onedir clean clean-all

PYINSTALLER_FLAGS = --noconfirm --name gigaview-exe --paths . \
	--add-binary "$(abspath gigaview/bin/gigaview-prepare):gigaview/bin"

native-prepare:
	cargo build --release --locked --manifest-path native/gigaview-prepare/Cargo.toml
	install -m 755 native/gigaview-prepare/target/release/gigaview-prepare gigaview/bin/gigaview-prepare

wheel-devel:
	uv pip install --python $(PYTHON) build
	$(PYTHON) -m build --wheel

pyinstaller-deps:
	uv pip install --python "$(PYTHON)" -e '.[pyinstaller]'

pyinstaller: pyinstaller-onefile

pyinstaller-onefile:
	"$(PYTHON)" -m PyInstaller $(PYINSTALLER_FLAGS) --onefile \
		--distpath dist --workpath build/pyinstaller/onefile --specpath build/pyinstaller/onefile \
		scripts/gigaview-exe.py

pyinstaller-onedir:
	"$(PYTHON)" -m PyInstaller $(PYINSTALLER_FLAGS) --onedir \
		--distpath dist/onedir --workpath build/pyinstaller/onedir --specpath build/pyinstaller/onedir \
		scripts/gigaview-exe.py

clean:
	rm -rf build dist .pytest_cache .mypy_cache
	find . -type d -name '__pycache__' -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete
	find . -maxdepth 1 -type d -name '*.egg-info' -prune -exec rm -rf {} +

clean-all: clean
	rm -rf .uv-venv .venv
