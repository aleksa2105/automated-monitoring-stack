# Minimal Ansible become plugin for Ubuntu 26.04+/26.10 sudo-rs compatibility.
# sudo-rs wraps `-p <prompt>` as `[sudo: <prompt>] Password:`, which fails
# built-in sudo.py's `startswith(prompt)` check. No changes needed on target hosts.
from __future__ import annotations

DOCUMENTATION = """
    name: sudo_rs
    short_description: Substitute User DO (GNU sudo + Ubuntu sudo-rs compatible)
    description:
        - Subclasses ansible.builtin.sudo so password prompt matching works with both GNU sudo and sudo-rs.
    options:
        become_user:
            description: User you become to execute the task
            default: root
            ini:
              - section: privilege_escalation
                key: become_user
            vars:
              - name: ansible_become_user
            env:
              - name: ANSIBLE_BECOME_USER
            keyword:
              - name: become_user
        become_exe:
            description: Sudo executable
            default: sudo
            ini:
              - section: privilege_escalation
                key: become_exe
            vars:
              - name: ansible_become_exe
            env:
              - name: ANSIBLE_BECOME_EXE
            keyword:
              - name: become_exe
        become_flags:
            description: Options to pass to sudo
            default: -H -S -n
            ini:
              - section: privilege_escalation
                key: become_flags
            vars:
              - name: ansible_become_flags
            env:
              - name: ANSIBLE_BECOME_FLAGS
            keyword:
              - name: become_flags
        become_pass:
            description: Password to pass to sudo
            required: False
            vars:
              - name: ansible_become_password
              - name: ansible_become_pass
            env:
              - name: ANSIBLE_BECOME_PASS
        sudo_chdir:
            description: Optional directory to change to before invoking sudo
            type: string
            required: False
            vars:
              - name: ansible_sudo_chdir
"""

from ansible.module_utils.common.text.converters import to_bytes
from ansible.plugins.become.sudo import BecomeModule as SudoBecomeModule


class BecomeModule(SudoBecomeModule):
    name = "sudo_rs"

    fail = (
        "Sorry, try again.",
        "Authentication failed",
    )
    missing = (
        "Sorry, a password is required to run sudo",
        "sudo: a password is required",
        "interactive authentication is required",
    )

    def check_password_prompt(self, b_output: bytes) -> bool:
        if self.prompt:
            b_prompt = to_bytes(self.prompt).strip()
            return any(b_prompt in line for line in b_output.splitlines())
        return False
