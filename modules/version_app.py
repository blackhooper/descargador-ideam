"""Version del codigo que esta corriendo (commit de git) y de Python, para saber si un reinicio tomo los cambios."""
import os
import sys

_RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _commit():
    try:
        git = os.path.join(_RAIZ, ".git")
        with open(os.path.join(git, "HEAD"), encoding="utf-8") as f:
            cabeza = f.read().strip()
        if not cabeza.startswith("ref:"):
            return cabeza[:7]
        ref = cabeza.split(" ", 1)[1]
        try:
            with open(os.path.join(git, ref), encoding="utf-8") as f:
                return f.read().strip()[:7]
        except OSError:
            with open(os.path.join(git, "packed-refs"), encoding="utf-8") as f:
                for linea in f:
                    if linea.strip().endswith(" " + ref):
                        return linea[:7]
    except OSError:
        pass
    return "sin dato"


VERSION = f"código {_commit()} · Python {sys.version_info.major}.{sys.version_info.minor}"
