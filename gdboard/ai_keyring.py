"""Chave do 9Router no Secret Service da sessão Linux."""
import os
import subprocess
import sys


def router_key(endpoint, key=None):
    # Chave por endpoint: mudar de servidor não reutiliza a credencial anterior.
    action = ["lookup"] if key is None else ["clear"]
    if key:
        action = ["store", "--label=GDTech BoardView — 9Router"]
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        # secret-tool é do sistema e não deve carregar bibliotecas do AppImage.
        env.pop("LD_LIBRARY_PATH", None)
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    try:
        result = subprocess.run(["secret-tool", *action, "application", "gdtech-boardview",
                                 "provider", "9Router", "endpoint", endpoint],
                                input=key or "", capture_output=True, text=True, env=env, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Chaveiro indisponível. Confira se o Secret Service está ativo e desbloqueado.") from exc
    if result.returncode == 0:
        return result.stdout.rstrip("\n")
    if result.returncode == 1 and not result.stderr and not key:
        return ""  # Nenhuma chave para consultar ou remover.
    raise ValueError("Não foi possível acessar o chaveiro. Desbloqueie-o e tente novamente.")
