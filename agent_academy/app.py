"""Standalone entry point: streamlit run agent_academy/app.py"""

import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_academy import ui  # noqa: E402

st.set_page_config(page_title="Agent Academy", page_icon=":material/school:", layout="wide")
page = st.navigation([
    st.Page(ui.render_patterns, title="Agent patterns", url_path="patterns", default=True),
    st.Page(ui.render_callflow, title="Call flow", url_path="callflow"),
    st.Page(ui.render_evals, title="Agent evals", url_path="evals"),
    st.Page(ui.render_readiness, title="Agent readiness", url_path="readiness"),
])
st.title(page.title)
page.run()
