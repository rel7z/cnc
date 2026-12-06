# InternetMap fleet: seven workers and one controller

Status: preparation only. No resources have been created for this request.
The deployment profile is awaiting the user's answer to the pending question.
Credentials are not included in this document or repository configuration.

## Requested topology

| Role | Count | Clean InternetMap responsibilities |
| --- | ---: | --- |
| Controller | 1 | Dataset catalog, PostgreSQL, source acquisition, private worker API, dashboard, verified exports and S3 receipts |
| Worker | 7 | Permanent Go homepage inventory agents, bounded adaptive concurrency, durable result spool and authenticated result upload |

The alternative collector-only profile enables dataset acquisition and leaves
website scanning disabled. Its processing layout must be finalized before
deployment; this document does not claim seven distributed CT collectors exist.

This fleet specification does not restore the previous CNC workloads or tools.
It contains no password guessing, login attempts, exploit modules, or arbitrary
third-party worker payloads. CT and Common Crawl inputs contain candidate names;
WordPress verification remains a distinct homepage observation.

## Deployment gates

1. Resolve the profile question: clean InternetMap or dataset collectors only.
2. Inspect the authorized provider account and existing resource inventory.
3. Resolve region, available machine sizes, quota and the resulting price from
   current provider data. Previous machine sizes are not assumed from names.
4. Reuse matching resources where appropriate; do not delete or rebuild existing
   machines as part of this new request.
5. Provision exactly one controller and seven workers in the chosen private
   network. Bind worker APIs to private interfaces; keep administrator access
   separate from worker tokens. Store secrets outside the repository.
6. Test source/database migrations on an isolated **server-side** test database.
   Do not run collectors, scanners, or application test services on the desktop.
7. Deploy the selected profile and verify private connectivity, worker identity,
   service health, durable uploads and dataset backup receipts.

Bulk CT collection is a separate explicit operation with a target of 10–50
million new domains. Provisioning this topology does not authorize automatically
starting that collection or a website scan. Prepared bulk-collector code remains
unexecuted and must be validated on the server before being enabled.

The benchmark runner now discovers the registered fleet size rather than
requiring eight workers. `--expected-workers 7` pins the intended count, and
automatic confirmation inherits it. This code change has not been run locally.

## Completion evidence

Provider inventory must show the eight intended instances. Controller and worker
service state, authenticated API registrations and test results must establish
the chosen profile is operational. A configuration file or accepted API request
alone does not prove provisioning or deployment completed.
