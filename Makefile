PYTHON ?= python3
DUFS_BIN ?= $(HOME)/.local/bin/dufs

.PHONY: check unit

unit:
	$(PYTHON) -B -W error -m unittest discover -s tests -v

check:
	@test -x "$(DUFS_BIN)" || { echo "Set DUFS_BIN to the Dufs 0.47.0 executable"; exit 1; }
	$(PYTHON) -m compileall -q workbrain server tests setup_device.py
	$(PYTHON) -m tabnanny .
	DUFS_BIN="$(DUFS_BIN)" $(PYTHON) -B -W error -m unittest discover -s tests -v
