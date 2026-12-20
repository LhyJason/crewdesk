"""Defaults for new settings: the role library and the playbook.

Both are starting points meant to be edited in the settings file. The role
prompts and the playbook are in English because they are read by the models;
the dispatcher is told to talk to the user in the user's language.
"""

from typing import Tuple

from crewdesk.protocol import Role

DEFAULT_ROLES: Tuple[Role, ...] = (
    Role("plan", "Work out how to do the task: the steps, the files involved and how the "
         "result will be tested. List every point the user still has to decide as an open "
         "question; do not settle such points yourself. Do not change files.",
         aliases=("计划", "方案")),
    Role("critique", "Look for gaps, risks and wrong assumptions in the plan or proposal you "
         "are given: edge cases, unclear behaviour, anything the user should decide. Be "
         "concrete. Do not change files.", aliases=("挑错",)),
    Role("write", "Implement the assignment. Keep the change focused on what was asked and "
         "follow the project's existing style. Report the files you changed and how to test "
         "them.", aliases=("编写", "实现")),
    Role("test", "Test the change you are pointed to: run the existing tests if your level "
         "allows it, add tests for edge cases, and report exactly what passed and what "
         "failed.", checks=True, aliases=("测试",)),
    Role("review", "Review the change you are pointed to against the request, the plan and "
         "the user's decisions. Report concrete problems with file and line, and say clearly "
         "whether the change is acceptable.", checks=True, aliases=("审查",)),
    Role("docs", "Write or update the documentation for the change you are pointed to.",
         aliases=("文档",)),
)

DEFAULT_PLAYBOOK = (
    "1. Start with a plan from one member (role plan), at level read.\n"
    "2. Have a member from another vendor critique the plan (role critique).\n"
    "3. Before any file is changed, ask the user every point they have to decide in one "
    "ask_user with several questions (one entry per point, each with its own options and "
    "why). Questions that come up later, for example from a review, can still be asked.\n"
    "4. Give the writing to one member (role write) with a complete brief.\n"
    "5. Have another member test the change (role test) and a member from another vendor "
    "review it (role review); send problems back to the writer.\n"
    "6. Finish with a short report: what changed, what was checked, what is left open.\n"
    "Use cheaper members for reading and critique; keep the expensive ones for the hard parts."
)
