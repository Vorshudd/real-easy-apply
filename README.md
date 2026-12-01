# Real Easy Apply

A desktop helper that goes through LinkedIn job search results and fills in **Easy Apply** forms for you, using answers you save once. It runs a real Chromium window, so you can watch it, step in, and confirm before anything is submitted.

> ⚠️ **Disclaimer.** Automating LinkedIn violates the [LinkedIn User Agreement](https://www.linkedin.com/legal/user-agreement). Your account may be restricted. Use at your own risk, keep the limits low, and review what is being sent. This project is not affiliated with LinkedIn.

## Features

- **Settings window** (Tkinter): searches, filters, limits, speed, answers. Everything is saved between runs.
- **Works on the search page.** Reads the job cards, skips jobs without Easy Apply and jobs you have already applied to without opening them, then applies in the right-hand pane.
- **Leaves pre-filled fields alone.** LinkedIn fills in your email, phone and resume, and sometimes answers from earlier applications. Only empty fields are touched.
- **Saved answers** are matched by part of the question text (case-insensitive). If several keys match, the longest one wins.
- **Unknown question:** the run pauses and a dialog shows the question with its options. Answer it and optionally save the answer for next time.
- **Yes/No and dropdown questions** can always be shown to you, with the saved answer pre-selected (on by default).
- **Multi-choice checkbox questions** (for example, "Geographical mobility preferences"): pick several options in a list. They are saved as `Option A; Option B`.
- **Never guesses.** If the bot can't tell which question a group of options belongs to, it pauses and asks you to answer in the browser.
- **Optional questions** (no `*`) with no saved answer are left empty.
- **Form errors** ("This field is required"): the bot fills every empty field once more. If the error is still there, it pauses so you can fix the form in the browser. It never loops.
- **Confirm before submitting** (on by default) and a **Dry run** mode that stops at the Submit button.
- **Log** of every job (`applied`, `already_applied`, `skipped_*`). Skipped jobs can be retried on the next run.

## Requirements

- Python 3.9+ with Tkinter. It is included in the python.org installers for Windows and macOS. On Linux: `sudo apt install python3-tk`.
- [Playwright](https://playwright.dev/python/) 1.51+

## Install

```bash
git clone https://github.com/Vorshudd/real-easy-apply.git
cd real-easy-apply
pip install -r requirements.txt
playwright install chromium
```

## Run

```bash
python real_easy_apply.py
```

1. Set up your searches on the **Search** tab, one per line: `job title | location`.
2. Click **Start**. On the first run, sign in to LinkedIn in the browser window that opens. The session is kept, so you only do this once.
3. Answer new questions as they come up. Tick **Remember this answer** to save them.

Start with **Dry run** turned on and check that the answers look right.

## Settings

| Setting | Meaning |
|---|---|
| Date posted / Workplace type | The same filters as on LinkedIn |
| Speed | `Safe` / `Normal` / `Fast`: scales the pauses between actions and applications. Faster means a higher risk of restrictions |
| Max applications per run | Stops after this many submitted applications |
| Pages per search | 25 jobs per page |
| Phone | Used only if the phone field is empty |
| Exclude job titles / companies | Comma-separated, matched by substring |
| Confirm before submitting | Asks before each submit. Off means it submits automatically |
| Dry run | Goes up to Submit but doesn't send |
| Retry skipped jobs | Jobs skipped for an unknown question, a form error, a timeout or a dry run are tried again next time |
| Leave optional questions empty | Optional fields with no saved answer stay empty |
| Always ask on Yes/No and dropdown questions | Shows every choice question, with the saved answer pre-selected |

### Answers

The **Answers** tab holds the keys and answers. A key is part of a question:

| Key | Answer | Matches |
|---|---|---|
| `how many years` | `3` | any "How many years of experience…" question |
| `with python` | `2` | "…experience with Python…" (more specific than the key above, so it wins) |
| `notice period` | `1 month` | "What is your notice period?" |

Be careful with short keys: `with java` also matches "with JavaScript".

## Where data is stored

Nothing personal is written next to the script, so the folder can be shared as it is.

| OS | Folder |
|---|---|
| Windows | `%LOCALAPPDATA%\RealEasyApply` |
| macOS | `~/Library/Application Support/RealEasyApply` |
| Linux | `~/.local/share/RealEasyApply` |

The folder contains:

- `li_config.json`: settings and answers
- `applied_jobs.csv`: the log
- `li_profile/`: the browser profile with your LinkedIn session
- `li_debug/`: screenshots and HTML saved when something goes wrong

To use a different folder, set the `REAL_EASY_APPLY_HOME` environment variable. The **Open data folder** button opens the folder.

## Troubleshooting

- **`found 0 jobs`**: LinkedIn may have changed the layout. A screenshot and HTML are saved to `li_debug/`. Please open an issue and attach the screenshot. Check the HTML for personal data before sharing it.
- **The bot stops on a form**: the dialog tells you why. Fix the form in the browser and click **Yes**, or click **No** to skip the job.
- **The LinkedIn UI language** must be English.

## License

MIT
