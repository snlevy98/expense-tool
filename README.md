# Expense Tracker

A self-hosted household expense tracking app with AI-powered transaction categorization, budget management, automatic bank sync via Plaid, and multi-source import (CSV, Excel, Amazon order history).

**Stack:** FastAPI (Python) · PostgreSQL · React · Supabase Auth · Claude · Render · Vercel

---

## Table of Contents

1. [How It Works](#how-it-works)
2. [External Services Overview](#external-services-overview)
3. [Step 1 — Supabase (Auth + Database)](#step-1--supabase-auth--database)
4. [Step 2 — Claude (AI)](#step-2--claude-ai)
5. [Step 3 — Deploy the Backend on Render](#step-3--deploy-the-backend-on-render)
6. [Step 4 — Deploy the Frontend on Vercel](#step-4--deploy-the-frontend-on-vercel)
7. [Step 5 — First Launch & Seed Data](#step-5--first-launch--seed-data)
8. [Running Locally](#running-locally)
9. [Customizing Categories](#customizing-categories)
10. [Environment Variable Reference](#environment-variable-reference)

---

## How It Works

1. You import bank transactions via CSV/Excel export from your bank, or upload your Amazon order history.
2. The backend cleans up raw bank descriptions into readable merchant names with Claude, then suggests a category for each transaction. A small classifier trained on what you already confirmed handles the merchants it knows; Claude handles the rest.
3. You review and confirm categories on the **Categorize** tab. Amazon orders can be itemized into individual line items.
4. The **Dashboard** and **Reports** tabs show spending breakdowns, budget vs. actual, trends over time, and recurring charges.
5. You manage budgets per category (or subcategory) on the **Budgets** tab.

---

## External Services Overview

| Service | Purpose | Free Tier |
|---|---|---|
| [Supabase](https://supabase.com) | User authentication & JWT tokens | Free (unlimited auth) |
| [Neon](https://neon.tech) or Supabase DB | PostgreSQL database | Free tier available |
| [Claude](https://platform.claude.com) | Merchant names, categories, recurring charges, budget suggestions | None: pay per use, cents a month, with a cap you set |
| [Plaid](https://dashboard.plaid.com) | Automatic bank/credit-card transaction sync | Free (Trial plan, 10 institutions) |
| [Render](https://render.com) | Backend API hosting | Free tier (spins down when idle) |
| [Vercel](https://vercel.com) | Frontend hosting | Free |

All services except Claude have free tiers sufficient for personal use. Claude is optional: without it the app works, and you pick categories the classifier can't by hand.

---

## Step 1 — Supabase (Auth + Database)

Supabase handles user login. It also provides the PostgreSQL database unless you use an alternative like Neon.

### 1a. Create a Supabase project

1. Go to [https://supabase.com](https://supabase.com) and click **Start your project**.
2. Sign up with GitHub or email.
3. Click **New project**.
4. Fill in:
   - **Name:** anything (e.g. `expense-tracker`)
   - **Database Password:** pick a strong password and save it — you'll need it for `DATABASE_URL`
   - **Region:** choose one close to you
5. Click **Create new project** and wait ~2 minutes for it to provision.

### 1b. Collect your Supabase credentials

In your project dashboard, go to **Project Settings → API**.

Copy and save these values:

| Value | Where to find it | Used as |
|---|---|---|
| Project URL | "Project URL" field | `SUPABASE_URL` and `VITE_SUPABASE_URL` |
| Anon public key | "Project API keys → anon public" | `VITE_SUPABASE_ANON_KEY` |
| JWT Secret | **Project Settings → API → JWT Settings → JWT Secret** | `SUPABASE_JWT_SECRET` |

### 1c. Get the database connection string

1. Go to **Project Settings → Database**.
2. Under **Connection string**, select the **URI** tab.
3. Copy the connection string. It looks like:
   ```
   postgresql://postgres:[YOUR-PASSWORD]@db.xxxxxxxxxxxx.supabase.co:5432/postgres
   ```
4. Replace `[YOUR-PASSWORD]` with the database password you set in step 1a.
5. Change `postgresql://` to `postgresql+asyncpg://` — this is required for the async Python driver.

Your final `DATABASE_URL` will look like:
```
postgresql+asyncpg://postgres:mypassword@db.xxxxxxxxxxxx.supabase.co:5432/postgres
```

> **Alternative database:** You can use [Neon](https://neon.tech) instead of Supabase's built-in Postgres. Create a free project on Neon, copy its connection string, and apply the same `+asyncpg` prefix change. Supabase is still required for authentication regardless.

### 1d. Enable email authentication

1. In your Supabase project, go to **Authentication → Providers**.
2. Confirm **Email** is enabled (it is by default).
3. Optionally, go to **Authentication → Settings** and disable **"Enable email confirmations"** so you can log in immediately without verifying your email.

### 1e. Create your user account

1. Go to **Authentication → Users** in the Supabase dashboard.
2. Click **Add user → Create new user**.
3. Enter the email and password you want to use to log in to the app.
4. Click **Create user**.

This is the login you'll use on the app's login page.

---

## Step 2 — Claude (AI)

Claude turns raw bank descriptions into clean merchant names (e.g. `SQ *COFFEE SHOP 1234 TX` → `Local Coffee Shop`), suggests categories, spots recurring charges and suggests budgets.

1. Go to [https://platform.claude.com](https://platform.claude.com), sign up, and add a small amount of credit.
2. Create a separate workspace for this app and give it a monthly spend limit.
3. Create an API key in that workspace and copy it.

Save this as `ANTHROPIC_API_KEY`.

`AI_MONTHLY_BUDGET_USD` is the app's own cap. It adds up what each call cost in the `ai_usage` table and stops calling Claude when the month (UTC) reaches the cap. The workspace limit is the backstop.

If the key, the model or the cap is missing, or the cap is reached, only the AI features stop. Transactions keep waiting for a suggestion, and **Auto-categorize** says why.

---

## Step 3 — Deploy the Backend on Render

### 3a. Create a Render account

1. Go to [https://render.com](https://render.com) and sign up. GitHub sign-in is easiest since you'll need to connect your repo.

### 3b. Create a new Web Service

1. In the Render dashboard, click **New → Web Service**.
2. Connect your GitHub account if prompted, then select your fork of this repository.
3. Configure the service:

   | Field | Value |
   |---|---|
   | **Name** | `expense-tracker-api` (or anything you like) |
   | **Region** | Choose one close to you |
   | **Branch** | `main` |
   | **Root Directory** | `backend` |
   | **Runtime** | `Python 3` |
   | **Build Command** | `pip install -r requirements.txt` |
   | **Start Command** | `alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port $PORT` |
   | **Instance Type** | Free |

### 3c. Add environment variables

In the same setup screen (or later under **Environment → Environment Variables**), add the following. Click **Add Environment Variable** for each:

| Key | Value |
|---|---|
| `DATABASE_URL` | Your `postgresql+asyncpg://...` string from Step 1c |
| `SUPABASE_URL` | Your Supabase project URL from Step 1b |
| `SUPABASE_JWT_SECRET` | Your JWT secret from Step 1b |
| `ANTHROPIC_API_KEY` | Your key from Step 2 |
| `CLAUDE_MODEL` | `claude-haiku-5-5` |
| `AI_MONTHLY_BUDGET_USD` | Dollars per month, e.g. `1` |
| `ENVIRONMENT` | `production` |
| `ALLOWED_ORIGINS` | Your Vercel frontend URL — you'll get this in Step 4, so come back and add it after |

> `ALLOWED_ORIGINS` accepts a comma-separated list. If you have a custom domain, include both:
> `https://my-app.vercel.app,https://expenses.mydomain.com`

> **Thread limit.** The backend runs numpy's and scikit-learn's math libraries on one thread each: `app/__init__.py` sets `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS` and `MKL_NUM_THREADS` to `1` unless they are already set. Otherwise they start a thread per core of the host, and on a small instance training the category classifier can stall for many minutes. You don't need to set them on Render. If you have, they can stay or go: a value set there wins.

4. Click **Create Web Service**. Render will build and deploy automatically. The first deploy takes ~3 minutes.

### 3d. Copy your backend URL

Once deployed, Render shows a public URL at the top of the service page:
```
https://expense-tracker-api.onrender.com
```
Save this — you'll need it in Step 4.

> **Note on free tier:** Render's free tier spins down services after 15 minutes of inactivity. The first request after idle takes ~30 seconds to wake up. A paid plan ($7/month) keeps it always on.

---

## Step 4 — Deploy the Frontend on Vercel

### 4a. Create a Vercel account

1. Go to [https://vercel.com](https://vercel.com) and sign up. GitHub sign-in is easiest.

### 4b. Import the project

1. In the Vercel dashboard, click **Add New → Project**.
2. Import your GitHub repository.
3. Vercel will auto-detect it as a Vite project. Set the root directory:

   | Field | Value |
   |---|---|
   | **Root Directory** | `frontend` |
   | **Framework Preset** | `Vite` (auto-detected) |
   | **Build Command** | `npm run build` (auto-detected) |
   | **Output Directory** | `dist` (auto-detected) |

### 4c. Add environment variables

Before clicking **Deploy**, expand the **Environment Variables** section and add:

| Key | Value |
|---|---|
| `VITE_SUPABASE_URL` | Your Supabase project URL from Step 1b |
| `VITE_SUPABASE_ANON_KEY` | Your Supabase anon key from Step 1b |
| `VITE_API_URL` | Your Render backend URL from Step 3d with `/api` appended: `https://expense-tracker-api.onrender.com/api` |

4. Click **Deploy**. Build takes ~1 minute.

### 4d. Update ALLOWED_ORIGINS on Render

Once Vercel finishes, copy your frontend URL (e.g. `https://my-app.vercel.app`).

Go back to Render → your service → **Environment**, update `ALLOWED_ORIGINS` to that URL, and click **Save Changes**. Render will redeploy automatically.

---

## Step 5 — First Launch & Seed Data

### 5a. Confirm migrations ran

The database tables are created automatically when the backend starts (the start command runs `alembic upgrade head`). After the first Render deploy completes successfully, your database is ready.

### 5b. Seed the default categories

The app needs a set of categories and subcategories before you can start categorizing transactions. You run this seed script once from your local machine.

1. Clone the repository if you haven't already:
   ```bash
   git clone https://github.com/your-username/expense-tool.git
   cd expense-tool/backend
   ```

2. Create a Python virtual environment and install dependencies:
   ```bash
   python -m venv venv
   source venv/bin/activate        # Windows: venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. Create a `.env` file in the `backend/` directory containing just your database URL:
   ```
   DATABASE_URL=postgresql+asyncpg://postgres:mypassword@db.xxxxxxxxxxxx.supabase.co:5432/postgres
   ```

4. Run the seed script:
   ```bash
   python seed_categories.py
   ```

   You should see output like:
   ```
   + Category: Debt
       + Car Loan
       + Taxes (federal)
   ...
   Done. Created 13 categories and 34 subcategories.
   ```

> **Customize first:** Before running, open `seed_categories.py` and edit the `SEED` list to match your own spending categories. See [Customizing Categories](#customizing-categories) below.

### 5c. Log in

Open your Vercel frontend URL in a browser and log in with the email and password you created in Step 1e. You're ready to start importing transactions.

---

## Running Locally

### Prerequisites

- Python 3.12+
- Node.js 18+
- A PostgreSQL database (you can use your Supabase or Neon database, or run Postgres locally)

### Backend

```bash
cd backend

# Create and activate a virtual environment
python -m venv venv
source venv/bin/activate    # Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Create your environment file (see values below)
cp .env.example .env

# Run database migrations
alembic upgrade head

# Seed categories (first time only)
python seed_categories.py

# Start the development server
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

**`backend/.env`**
```
DATABASE_URL=postgresql+asyncpg://postgres:password@localhost:5432/expense_tracker
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_JWT_SECRET=your-jwt-secret
ANTHROPIC_API_KEY=your-claude-key
CLAUDE_MODEL=claude-haiku-5-5
AI_MONTHLY_BUDGET_USD=1
ENVIRONMENT=development
```

### Frontend

```bash
cd frontend

# Install dependencies
npm install

# Create your environment file (see values below)
cp .env.example .env.local

# Start the development server
npm run dev
```

The app will be available at `http://localhost:5173`. The Vite dev server automatically proxies `/api` requests to `http://localhost:8000` so no CORS configuration is needed locally.

**`frontend/.env.local`**
```
VITE_SUPABASE_URL=https://your-project.supabase.co
VITE_SUPABASE_ANON_KEY=your-supabase-anon-key
VITE_API_URL=http://localhost:8000/api
```

---

## Customizing Categories

The default categories in `backend/seed_categories.py` reflect a specific household's budget structure. Edit the `SEED` list before running the seed script to use your own:

```python
SEED = [
    ("Category Name", "#hexcolor", ["Subcategory 1", "Subcategory 2"]),
    ("Housing",       "#3b82f6",   ["Rent", "Utilities", "Internet"]),
    ("Food",          "#f59e0b",   ["Groceries", "Restaurants", "Coffee"]),
    ("Transport",     "#10b981",   ["Gas", "Car Insurance", "Parking"]),
    # add as many as you need...
]
```

Each entry is:
- **Category name** — displayed throughout the app and in reports
- **Hex color** — used in charts and the color dot next to the category name
- **Subcategories** — optional sub-groupings; an empty list `[]` is fine if you don't need them

The seed script is safe to re-run — it skips anything that already exists.

---

## Environment Variable Reference

### Backend

| Variable | Required | Description |
|---|---|---|
| `DATABASE_URL` | Yes | PostgreSQL connection string. Must start with `postgresql+asyncpg://`. |
| `SUPABASE_URL` | Yes | Your Supabase project URL (e.g. `https://xxxx.supabase.co`). |
| `SUPABASE_JWT_SECRET` | Yes | JWT secret from Supabase → Project Settings → API → JWT Settings. |
| `ANTHROPIC_API_KEY` | For AI | Claude API key. Without it the AI features stop and the rest of the app works. |
| `CLAUDE_MODEL` | For AI | Model ID, e.g. `claude-haiku-5-5`. It has to have a price in `app/services/ai_usage.py`, or no call is made. |
| `AI_MONTHLY_BUDGET_USD` | For AI | Spending cap in dollars per calendar month (UTC), e.g. `1`. |
| `PLAID_CLIENT_ID` | No | Plaid client ID. Without it the Plaid endpoints are disabled and import is CSV-only. |
| `PLAID_SECRET` | No | Plaid secret for the environment named in `PLAID_ENV`. |
| `PLAID_ENV` | No | `sandbox` (default) or `production`. |
| `PLAID_WEBHOOK_URL` | No | Full public URL of the webhook receiver, e.g. `https://your-api.onrender.com/api/plaid/webhook`. Enables automatic syncs; without it, sync is on-demand from Settings. |
| `PLAID_TOKEN_ENCRYPTION_KEY` | No | Fernet key used to encrypt Plaid access tokens at rest. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Strongly recommended in production; don't lose or rotate it casually — stored tokens can't be decrypted without it. |
| `PLAID_SYNC_START_DATE` | No | Earliest transaction date to ingest from Plaid, ISO format (e.g. `2026-01-01`). Set it to the day after your last CSV import so the Plaid backfill doesn't duplicate history already in the database. Empty = backfill up to 730 days. |

**Plaid setup:** create a team at [dashboard.plaid.com](https://dashboard.plaid.com), apply for the free Trial plan with the **Transactions** product, and register your frontend URL under **Developers → API → Allowed redirect URIs** (required for OAuth banks like Chase or Bank of America). Connect banks from the app's **Settings → Connected Banks** panel. Synced transactions arrive uncategorized, are AI-categorized in the background, and are reviewed in the Categorize tab; Venmo and Amazon keep their dedicated import flows.
| `ALLOWED_ORIGINS` | Yes (prod) | Comma-separated list of allowed frontend origins for CORS. Example: `https://my-app.vercel.app,https://expenses.mydomain.com`. Not needed for local development. |
| `ENVIRONMENT` | No | Set to `production` on Render. Defaults to `development`. |

### Frontend

| Variable | Required | Description |
|---|---|---|
| `VITE_SUPABASE_URL` | Yes | Your Supabase project URL. |
| `VITE_SUPABASE_ANON_KEY` | Yes | Supabase anon/public key, used for sign-in only. It is public by design, and safe to expose because the database refuses it: the `close_public_access` migration removes its access to every table, including ones added later. |
| `VITE_API_URL` | Yes | Full URL to the backend API including the `/api` suffix. Example: `https://your-api.onrender.com/api`. |
