# GAC Intel — SWGOH Analyzer

## Setup

1. **Install dependencies:**
   ```
   pip install -r requirements.txt
   pip install anthropic
   ```

2. **Set your Anthropic API key** (needed for AI summaries):

   On Windows (Command Prompt):
   ```
   set ANTHROPIC_API_KEY=your-key-here
   ```
   On Mac/Linux:
   ```
   export ANTHROPIC_API_KEY=your-key-here
   ```
   Get a key at https://console.anthropic.com

3. **Start the backend** (in the same terminal):
   ```
   python app.py
   ```

4. **Open your browser** and go to:
   ```
   http://127.0.0.1:5000
   ```

## Usage

1. Enter your SWGOH Player ID or Ally Code
2. Click a match to see that match's offense breakdown
3. Click "Summarize All" to see totals across all recent matches
4. An AI analysis appears automatically with tactical tips

## Notes

- Analyzes your last 6 matches (change MAX_MATCHES in app.py to adjust)
- Wins only show squads used more than once
- Keep the terminal running while using the site
