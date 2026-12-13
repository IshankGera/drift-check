"""A tiny app pinned to old versions, to try drift-check's GitHub Action on a real pull request."""
import openai
from rich.console import Console


def ask(prompt: str) -> str:
    response = openai.ChatCompletion.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": prompt}],
    )
    return response["choices"][0]["message"]["content"]


if __name__ == "__main__":
    Console().print("[bold]drift-check demo[/bold]")
