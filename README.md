# Cruz Scribe

A Zoom meeting bot that transcribes meetings and answers questions out loud when addressed by name.

Status: Phase 1 (scaffold). See the plan in `docs/CruzScribe-Plan.md`.

## Layout

- `src/`: application code
- `tests/`: tests
- `config/`: settings (copy `settings.example.json` to `settings.json` and edit)
- `data/`: transcripts and audit logs (not committed)
- `docs/`: plan and notes

## Setup (PowerShell)

```powershell
cd C:\Users\vaibhav\Desktop\CruzScribe
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python src\hello.py
```
