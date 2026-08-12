from pathlib import Path
from job_resume_pipeline.config import BASELINE_RESUME_TEX, RESUMES_DIR
from job_resume_pipeline.resume_editor import replace_skills_section
from job_resume_pipeline.compiler import compile_latex_to_pdf

out_tex = RESUMES_DIR / "Manual_Test.tex"
skills_line = "\\skills{Python, Data Structures, Git}"
replace_skills_section(BASELINE_RESUME_TEX, out_tex, skills_line)
pdf = compile_latex_to_pdf(out_tex, RESUMES_DIR)
print(pdf)
