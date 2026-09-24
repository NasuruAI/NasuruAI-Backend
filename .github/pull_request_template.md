## What and why

<!-- What changes, and the problem it solves. Link the checklist item or issue. -->

## How it was tested

<!-- The tests you added or changed, and anything checked by hand. -->

## Backend checklist

- [ ] `make ci` passes locally
- [ ] New behaviour has tests; a bug fix has a test that failed before the fix
- [ ] Model changes come with their migration, and the migration is safe on a populated table
- [ ] No secrets, keys or personal data in code, fixtures or logs
- [ ] API changes are reflected in the OpenAPI schema (serializers in `serializers.py`, not `views.py`)
