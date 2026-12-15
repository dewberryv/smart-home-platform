"""Подставляет адрес вашего репозитория вместо OWNER/REPO в README.md и docs/cicd.md (бейдж, ссылки).

    python scripts/set_repo_links.py                       # возьмёт адрес из git remote origin
    python scripts/set_repo_links.py мойлогин имя-репо     # или укажите вручную
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ["README.md", "docs/cicd.md"]


def detect():
    url = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=ROOT, capture_output=True,
                         text=True).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?$", url)
    return (m.group(1), m.group(2)) if m else None


def main():
    pair = tuple(sys.argv[1:3]) if len(sys.argv) >= 3 else detect()
    if not pair:
        sys.exit("Не удалось определить репозиторий: укажите вручную: python scripts/set_repo_links.py ЛОГИН РЕПО")
    owner, repo = pair
    for name in FILES:
        path = ROOT / name
        if path.exists():
            text = path.read_text(encoding="utf-8")
            for placeholder, value in (("OWNER/REPO", f"{owner}/{repo}"), ("github.com/OWNER?", f"github.com/{owner}?"),
                                       ("repo_name=REPO", f"repo_name={repo}")):
                text = text.replace(placeholder, value)
            path.write_text(text, encoding="utf-8")
            print(f"обновлён {name}")
    print(f"Готово: https://github.com/{owner}/{repo}/actions")


if __name__ == "__main__":
    main()
