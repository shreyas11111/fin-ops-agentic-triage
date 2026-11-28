# Salesforce side

The local demo doesn't need any of this: `app/mock_salesforce.py` stands in for the org. These files are for connecting a real org, for example a free Developer Edition.

## What's here

`force-app/main/default/objects/Case/fields/` holds six custom fields on Case, in source format:

| Field | Type | Purpose |
| --- | --- | --- |
| `Triage_Txn_Id__c` | Text(64), External ID, Unique, case-sensitive | The upsert key. A retried sync lands on the same Case |
| `Triage_Category__c` | Text(40) | Exception category |
| `Triage_Reasons__c` | Long Text Area | Why the policy gate escalated |
| `Triage_Findings__c` | Long Text Area | What the rule checks found, including red flags |
| `Agent_Rationale__c` | Long Text Area | The resolution agent's explanation |
| `Policy_Citations__c` | Long Text Area | Cited policy section IDs, one per line |

The field elements (`externalId`, `unique`, `caseSensitive`, `length`, `type`, `visibleLines`) follow the Metadata API's CustomField reference. The files haven't been deployed to an org from this repo, so treat the first deploy as the test.

## Connecting a real org (manual steps)

1. Deploy the fields:

```bash
cd salesforce && sf project deploy start --target-org <your-org-alias>
```

2. Create an **External Client App** with OAuth enabled, scope **Manage user data via APIs (api)**, and the **client credentials flow** enabled. Assign an **integration user** to run the flow (Salesforce requires one).
3. Give the integration user create and edit on Case, and edit access to the six fields (field-level security), through a permission set.
4. Put the credentials in the environment, never in code. In AWS they go in the stack's Secrets Manager secret:

```bash
export SF_MY_DOMAIN_URL=https://<your-domain>.my.salesforce.com   # login.salesforce.com isn't supported for this flow
export SF_CLIENT_ID=<consumer key>
export SF_CLIENT_SECRET=<consumer secret>
export SALESFORCE_SYNC=1
```

5. Start the service (`uvicorn app.api:app`). Escalations sync within a couple of seconds. `GET /v1/salesforce/outbox` shows pending, synced and failed rows.

The client never sends `Status`, so an analyst's changes survive every re-sync, and it doesn't set `Origin`, whose picklist values vary by org.
