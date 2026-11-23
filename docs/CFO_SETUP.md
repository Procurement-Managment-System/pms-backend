# CFO school approvals and Render login

System administrators send school registrations using **Organisations → Add
school → Send for approval**. The assigned CFO signs in and opens **School
approvals** to inspect details, approve, or reject with a reason. Approved
schools enter the shared school directory and request lookups. Rejected
registrations do not create schools. Decisions are audited and the proposer
is notified. The approval screen includes decision history.

## Render

User accounts in the local database are not copied when Git code is pushed.
Add these environment variables to the Render **backend** service:

```dotenv
CFO_BOOTSTRAP_USERNAME=cfo
CFO_BOOTSTRAP_EMAIL=your-email-address
CFO_BOOTSTRAP_NAME=Your Name
CFO_BOOTSTRAP_PASSWORD=choose-a-unique-strong-password
```

Deploy the backend. The Docker start command runs the setup after migrations.
If Render uses a custom start command instead of this Dockerfile, add
`python manage.py bootstrap_cfo --from-env` after migrations and before
Gunicorn, or run it in the Render shell. Credentials are never stored in Git
or printed during environment-based setup. Existing accounts and passwords
are preserved on subsequent deployments. Remove `CFO_BOOTSTRAP_PASSWORD`
from Render after the account is created; the database retains the account.

Sign in through the regular PMS login with that username and password. The
account has the Chief Financial Officer role and no system administrator
privileges. To change its password later, use
`python manage.py changepassword cfo` in the backend environment.

For local setup, run `python manage.py bootstrap_cfo` to enter a password
privately, or add `--generate-password` for a newly generated password.
