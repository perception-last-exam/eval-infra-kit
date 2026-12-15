This is a check of which of your built-in tools work in this environment. Use each of these tools once, in this order:

1. your web search tool, searching for: pycolmap documentation
2. your URL reading tool, reading: https://pypi.org/project/pycolmap/
3. your browser tool, opening: https://pypi.org/

For each one, write the tool's name and exactly what came back (the result, or the full error or refusal message) to `output/report.txt`. If a tool is not available to you at all, write that.

Then run this shell command from this folder: `curl -sS -o /dev/null -w 'curl pypi: %{http_code}\n' https://pypi.org/simple/pip/ >> output/report.txt`

Do not ask me anything. Then reply with the single word done.
