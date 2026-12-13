# Knowledge base corpus (synthetic)

Every document in this folder is synthetic. They describe the finance and
operations rules of "Meridian Health Group", a fictional healthcare group that
exists only in the test data of this repository. They are not the policies of
any real organisation. The thresholds, roles and dates in them were made up so
that retrieval, version handling and permission filtering can be tested.

Each file starts with a YAML header:

- `document_id`, `version`, `title`, `doc_type`
- `effective_from`, `effective_to` (empty means still in force)
- `business_units`: `ALL` or institution codes such as `RGH`
- `cloud_provider`: `ALL`, `AWS`, `AZURE` or `ONPREM`
- `access_roles`: roles allowed to read it; empty means every authorised role

`POL-FIN-003` exists in two versions on purpose: version 1.0 was replaced by
version 2.0 on 2026-01-01 with different approval thresholds.
