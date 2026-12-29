-- Resume checks without fabricating a successful sync or losing real failures.
DELETE FROM sync_issues WHERE kind='discord';
UPDATE sync_issues SET retry_after=0 WHERE retry_after<>0;
