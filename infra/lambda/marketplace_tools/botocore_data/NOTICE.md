# Vendored AWS SDK service model: `context` (AWS Context)

`context/2022-07-26/` is the unmodified service model for AWS Context taken
from **botocore 1.44.23** (Apache License 2.0, https://github.com/boto/botocore).
It is here because the SDK versions pinned for the agent image
(boto3 1.43.83, requirements-aws.txt) predate the `context` client.

botocore loads extra models from the directory named by `AWS_DATA_PATH`:
the tools Lambda sets it to this folder inside its zip, and
`datainsights/deploy/context_client.py` sets it for the platform scripts and
tests. That lets the pinned boto3 build `boto3.client("context")` with no
version bump, and lets the tests validate every request against the real model.

To refresh: copy `botocore/data/context/<version>/` from a newer botocore here
and update the version above; `tests/test_context_layer.py` re-validates the
requests against whatever is vendored.
