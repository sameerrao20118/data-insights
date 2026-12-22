import os

import pytest
import yaml

from lab.data import synth
from lab.data.adapters import DuckDBAdapter


@pytest.fixture(scope="session")
def lab_data(tmp_path_factory):
    d = tmp_path_factory.mktemp("lab")
    info = synth.write(str(d))
    return str(d), info


@pytest.fixture(scope="session")
def adapter(lab_data):
    d, info = lab_data
    return DuckDBAdapter(os.path.join(d, "banklab.duckdb"), dataset_version=info["dataset_version"])


@pytest.fixture(scope="session")
def golden():
    from lab.contracts import Case
    from lab.run import GOLDEN

    g = yaml.safe_load(open(GOLDEN))
    return g, {c["id"]: Case(**c) for c in g["cases"]}
