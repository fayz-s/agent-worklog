# Security

Agent Worklog records concise summaries and evidence references. It must not store credential values, private keys, raw environment files, chat transcripts, large tool output, attachments, or copied source files.

The application rejects obvious secret assignments and private-key material, but automated detection is not a substitute for agent policy and human review.

Personal databases, WAL files, backups, exports, device identity, and generated reports must remain outside the source repository.
