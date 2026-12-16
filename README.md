# Qwixx online 🎲

Play Qwixx with friends in the browser — on phones or computers, over Wi-Fi or 4G.
No installs for players: open the link, type your name, play.

## How to play

1. Open the website and tap **✨ Create a new game**.
2. Tap **📤 Invite friends** and send them the link (or tell them the 4-letter game code).
3. Friends open the link, type their name and tap **Join game**.
4. The host chooses **who starts** and taps **▶ Start game**.

Chat, lobby music, full screen (⛶) and bigger/smaller text (A− / A+) are in the top corner.
Other players' sheets and penalties stay hidden until the game ends.

## Try it on your own computer first

```
python server.py
```
Then open http://localhost:8000

## Put it online for free (Render) — about 10 minutes, once

**1. Put the files on GitHub**
1. Make a free account at https://github.com and sign in.
2. Click **+** (top right) → **New repository**. Name it `qwixx`, choose **Public**, click **Create repository**.
3. Click **uploading an existing file**, drag in `server.py`, `requirements.txt`, `render.yaml` and `README.md`,
   then click **Commit changes**.

**2. Start it on Render**
1. Go to https://render.com and click **Get Started** → **GitHub** (sign in with your GitHub account).
2. Click **New +** → **Web Service** → choose your `qwixx` repository.
3. Fill in:
   - **Language / Runtime:** Python 3
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python server.py`
   - **Instance Type:** **Free**
4. Click **Create Web Service** and wait until it says **Live** (a few minutes).
5. Your game is at the address shown at the top, like `https://qwixx-xxxx.onrender.com`.
   Bookmark it / add it to your home screen.

## Good to know

- **First visit after a break is slow:** the free server sleeps after 15 minutes with no visitors and
  takes about a minute to wake up. Just wait and it loads.
- Games live only while people are playing. When the server sleeps or restarts, open games disappear —
  simply create a new one.
- Up to 5 players per game; any number of games at the same time.
- To update the game later: upload the new `server.py` to GitHub (same place, **Add file → Upload files**),
  then on Render click **Manual Deploy → Deploy latest commit**.
