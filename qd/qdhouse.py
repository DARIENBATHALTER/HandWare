"""What this set-up has. A part that is not installed leaves no button behind.

A part is here when its file is here: qdprint.py and qdreceipt.py
would be a printer that takes the pages (none is shipped; the buttons wait for one)."""
import importlib.util


def has(module):
    return importlib.util.find_spec(module) is not None


PRINTER = has("qdprint") and has("qdreceipt")
