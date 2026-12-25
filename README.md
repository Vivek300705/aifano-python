# aifano-python (unofficial sample)

A Python client for the [Aifano document API](https://docs.aifano.com/api-reference/introduction). Made from the public docs by Vivek Kumar Sulaniya. Not affiliated with Aifano.

One file, no dependencies. Python 3.10 or later.

```
pip install git+https://github.com/Vivek300705/aifano-python
```

## Use

```python
import os
from pathlib import Path
from aifano import Aifano

aifano = Aifano(os.environ["AIFANO_API_KEY"])

parsed = aifano.parse(Path("invoice.pdf"))
for chunk in parsed.value["chunks"]:
    print(chunk["content"])

# Give the first result instead of the file, and the parsing is not paid twice
invoice = aifano.extract(parsed, {
    "type": "object",
    "properties": {"invoice_number": {"type": "string"}, "total_amount": {"type": "number"}},
})
print(invoice.value["total_amount"], invoice.credits, "credits")
```

There are also `split`, `edit` and `pipeline`. A document can be a `Path`, an earlier result, or an address that starts with `https://`, `aifano://` or `jobid://`.

Many documents side by side:

```python
from pathlib import Path
from aifano import Aifano

def parse_all(aifano: Aifano, folder: Path) -> dict[str, object]:
    jobs = {file.name: aifano.submit("parse", file) for file in folder.glob("*.pdf")}
    return {name: aifano.wait(job_id).value for name, job_id in jobs.items()}
```

## What it takes care of

- **No lost results.** Every call starts a job and asks for its result until it is there. If the connection breaks while you wait, the client asks again.
- **No double cost.** A job is not sent again when the answer is lost, because it may be running. The error then has `unsure=True`, and `jobs()` shows what is there.
- **Limits.** It waits as long as the API says at a rate limit. When the month's credits are used up, it stops at once.
- **Every end of a job.** A failed, cancelled or very slow job raises `AifanoError` with a `code` and the `job_id`.

## Not clear in the docs

- The guide writes the job status as `COMPLETED`, the API file as `completed`. The client takes both.
- `edit_options` and `form_schema` are in the guide but not in the API file.
- A large parse result can come as a link. The docs do not say what is behind it. The client opens it and gives you what it finds.
- Webhooks are left out, because the docs do not describe what they send.

## Tested

`python -m unittest` uses a local stand-in that loses answers. It has not run with a real Aifano key.
