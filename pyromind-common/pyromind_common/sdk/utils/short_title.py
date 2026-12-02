"""Generate a short display name with the configured service model."""

import os

import httpx


async def generate_short_title(context: str) -> str:
    model = os.getenv("LLM_MODEL")
    key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not model or not key:
        return ""
    base = (os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    url = base.removesuffix("/chat/completions") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=4) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "Name this project briefly in the user's language. "
                                "Output only the name."
                            ),
                        },
                        {"role": "user", "content": context},
                    ],
                    "stream": False,
                },
            )
            response.raise_for_status()
            title = response.json()["choices"][0]["message"]["content"]
            return (
                " ".join(title.split()).strip('"“”')[:40]
                if isinstance(title, str)
                else ""
            )
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        return ""
