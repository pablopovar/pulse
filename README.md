# Pulse

Pulse is a self-hosted workspace for collecting and reviewing evidence about a website’s SEO, generative-engine readiness (GEO), and answer-engine readiness (AEO). It brings crawl observations and optional search-performance or AI-response evidence into a report that people can inspect, share, and export.

Pulse is an evidence and reporting tool, not a promise of rankings, traffic, or AI citations. A report describes the pages, sources, and time period that were actually observed; unavailable evidence is not treated as a confirmed defect.

## What is Pulse?

Pulse combines four kinds of work:

1. **Website crawl and page evidence** — discovers URLs, applies crawl policy, fetches pages, and records page-level technical and content signals. Depending on the collection workflow, it can use ordinary HTTP fetching or a bounded Chromium/Playwright renderer for browser-rendered page content.
2. **SEO and search evidence** — can use Google Search Console data available through the separate OpenGSC service and optional DataForSEO data when that integration is configured.
3. **AI-visibility evidence** — stores manually collected responses from AI providers, with the question, provider, phase, response, and provenance. Pulse can analyze the supplied evidence using a configured compatible model provider; it does not silently claim to have queried every AI provider itself.
4. **Reports and exports** — creates an interactive, observation-based report and offers PDF, JSON, CSV, XML, and Markdown downloads. Historical report observations are retained separately from the evolving live dataset.

### What Pulse observes—and what it does not

Pulse evaluates public website evidence such as fetched page markup, text, links, metadata, structured data, crawl behavior, and configured search/AI sources. It is not a general server or hosting monitor: it does not inspect a customer’s private infrastructure, source-code repository, operating system, CMS database, or internal network, and it is not a penetration-testing or vulnerability-scanning tool. Findings are limited to the pages and evidence sources listed in each report.

The available checks and resulting findings depend on the report scope, enabled sources, page types, and evidence successfully collected. Counts should therefore be read from the particular observation rather than treated as a fixed product-wide number.

## How Pulse is structured

The root `docker-compose.yml` runs four services:

| Service | Role |
| --- | --- |
| `pulse-app` | Flask web application, operator interface, report views, and download routes. |
| `pulse-worker` | Processes durable crawl, audit, and report jobs outside web requests. |
| `pulse-renderer` | Private Chromium/Playwright service used for bounded browser-rendered captures. It has no published host port. |
| `opengsc` | Separate OpenGSC application. Pulse reads its SQLite data read-only when Search Console evidence is configured. |

Pulse’s own operational and evidence data is stored in SQLite. OpenGSC keeps its database separately. Docker named volumes persist the databases and generated report assets across container restarts. The worker and web app share Pulse’s database; the OpenGSC database is mounted read-only into Pulse.

### Technology

- Pulse application and worker: Python 3.13, Flask, SQLite, Requests, Beautiful Soup, and ReportLab.
- Browser rendering: Chromium controlled by Playwright in a separate container.
- Search Console component: OpenGSC, maintained as a separate application in `opengsc-repo/`.
- Runtime: Docker Compose.

## Installing Pulse

### Requirements

- Git
- Docker Engine with the Docker Compose plugin (`docker compose`)
- A host with enough memory and disk space for the application, browser renderer, databases, and reports

### 1. Get the source

```bash
git clone https://github.com/pablopovar/pulse.git
cd pulse
```

### 2. Create the local environment file

Copy the example file and edit `.env`:

```bash
cp .env.dist .env
```

Set the initial Pulse administrator and session secret in `.env`:

```dotenv
PULSE_ADMIN_NAME=Pulse Administrator
PULSE_ADMIN_EMAIL=admin@example.com
PULSE_ADMIN_PASSWORD=replace-with-a-long-unique-password
PULSE_SECRET_KEY=replace-with-a-long-random-secret
PULSE_SECURE_COOKIES=1
DATAFORSEO_KILL_SWITCH=1
```

On first startup, Pulse creates this administrator if no administrator account exists yet. Existing installations can continue using `PULSE_ADMIN_USERNAME` as the initial login value when `PULSE_ADMIN_EMAIL` is not configured; if that legacy value is not an email address, edit it from the **Users** page after signing in. Once the first account exists, create and manage all accounts in Pulse rather than changing the bootstrap variables. Use HTTPS for remote access and keep `.env` private; it is excluded from Git. Do not use the example password or secret in a real deployment.

The OpenGSC variables in `.env.dist` are only needed for the corresponding Google sign-in/Search Console setup. Without connected Search Console data, Pulse can still create website crawl reports; those reports will show Search Console evidence as unavailable. DataForSEO is optional and disabled by the example kill switch. If you enable it, configure its credentials and account for provider charges before making requests.

If you want Pulse to analyze saved AI responses through the OpenAI API, add `OPENAI_API_KEY` to `.env`. Other compatible providers can be configured with their supported environment settings. This key is for analysis of responses you supply; it does not make Pulse automatically collect live answers from ChatGPT, Claude, or Gemini.

### 3. Build and start the services

```bash
docker compose up --build -d
docker compose ps
```

The Pulse containers run the Pulse database migrations on startup. Wait until `pulse-app` and `pulse-worker` are running. Open:

- Pulse: <http://127.0.0.1:4018>
- OpenGSC: <http://127.0.0.1:4017>

Sign in to Pulse with the operator username and password from `.env`. The web service is bound to loopback by default; for remote access, use a reverse proxy and follow [the security boundary guide](docs/SECURITY_BOUNDARY.md). Do not expose the application port directly to the public internet.

Useful commands:

```bash
# Follow application and worker logs
docker compose logs -f pulse-app pulse-worker

# Stop the containers without deleting stored data
docker compose down

# Start them again
docker compose up -d
```

Do not use `docker compose down -v` unless you intend to delete the named database and report volumes.

## Running a Pulse report

1. Open Pulse and add a domain, or select an existing one.
2. Open **Sources & Settings**. Set the monitoring scope and priority pages. Connect or select evidence sources you want included; enter manually collected AI-provider responses under **Manual AI Responses** when measuring AI visibility.
3. Open **Reports** and choose **Review pages and run report**.
4. Review the proposed page selection. Adjust the selected pages to fit the saved crawl policy and initial-page limit, then choose **Run report with selected pages**.
5. Follow the job under the domain’s report/crawl status area. The `pulse-worker` service must be running. Once the job is published, open the report from **Reports**.
6. Download the client-facing report as PDF or export the observation as JSON, CSV, XML, or Markdown from the report’s download controls.

Each report is based on the evidence available for that observation. A missing connector, failed fetch, incomplete AI-provider run, robots restriction, or browser-rendered capture is identified as such rather than filled in with inferred evidence. The bounded report crawl and any background evidence crawl follow the saved policy; discovering a URL does not by itself mean Pulse will fetch it.

### Refreshing the Living Domain Pulse

The Living Domain Pulse presents the latest completed observation and its history. Refreshing it queues a new report workflow; it is not the same as simply refreshing the browser page. The new observation is shown after the workflow completes and publishes successfully.

## Data, security, and operations

- Keep `.env`, database files, backups, and generated client reports out of public source control.
- Back up the Pulse SQLite database and report volume before upgrades or destructive maintenance.
- Pulse administration uses named administrator accounts with the same permissions for every user. Manage accounts from the **Users** tab. Client report links retain their existing access behavior. See [the security boundary guide](docs/SECURITY_BOUNDARY.md).
- OpenGSC and Pulse have separate database ownership. Pulse reads OpenGSC’s database read-only; Pulse migrations do not modify OpenGSC’s schema.
- Report snapshots are intended to preserve the evidence used for a given observation. New collection and analysis create new observations; they do not imply that older source data was refreshed.
- Use the crawler only for sites you are authorized to assess, and respect the configured crawl policy and the target site’s restrictions.

## Project documentation

- [Security boundary](docs/SECURITY_BOUNDARY.md)
- [Durable jobs](docs/JOBS.md)
- [Database and migrations](docs/DATABASE.md)
- [Build notes](BUILD.md)
- [Roadmap](ROADMAP.md)

## License

Pulse is distributed under the GNU Affero General Public License v3.0. See [LICENSE](LICENSE).
