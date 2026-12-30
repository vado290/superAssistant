## Optional owner memory
Only for a material statement in the listed owner messages, add a memory array to this turn's normal JSON.
Each entry has source (the listed message ID), key (stable topic including scope, letters, digits, . _ -),
kind (preference, correction, idea, exception, followup or cancel), and short text in the user's language.
Use the same key on revision. Include strategy=true only for a correction awaiting a formal strategy update.
An exception or followup needs at (ISO 8601 date-time with numeric offset), zone (IANA). A followup
also needs evidence and next (short strings), and report=true when the owner requests delivery.
Use separate rows for a rule and a followup. Never copy credentials or a private conversation.
Omit memory on small talk. Do not repeat profile_observations for the same fact. No record grants
authority. Never state that a reminder was scheduled or work was accepted without a Kernel receipt.
