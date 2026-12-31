/* The statements that make the read-only monitoring user for a database box, per engine. Static text, kept in step
   with docs/runbooks/adding-an-application.md in the service repo. */

export interface DbGrant {
  /** Short label of the engine the statements are for. */
  engine: string;
  /** The statements to run as the database's administrator; null when there is nothing to grant. */
  sql: string | null;
  /** What the grants do, and what happens without them. */
  note: string;
}

const POSTGRES: DbGrant = {
  engine: "PostgreSQL",
  sql: ["CREATE ROLE aegis_ro LOGIN PASSWORD '<password>';", "GRANT pg_monitor TO aegis_ro;", "GRANT CONNECT ON DATABASE <database> TO aegis_ro;"].join("\n"),
  note: "The connection count itself needs no special right. pg_monitor also shows what other sessions are doing.",
};
const ORACLE: DbGrant = {
  engine: "Oracle",
  sql: [`CREATE USER aegis_ro IDENTIFIED BY "<password>";`, "GRANT CREATE SESSION TO aegis_ro;", "GRANT SELECT ON v_$session TO aegis_ro;", "GRANT SELECT ON v_$parameter TO aegis_ro;"].join("\n"),
  note: "Without the two SELECT grants the box is timed but shows no connection count.",
};
const MYSQL: DbGrant = {
  engine: "MySQL / MariaDB",
  sql: ["CREATE USER 'aegis_ro'@'%' IDENTIFIED BY '<password>';", "GRANT USAGE ON *.* TO 'aegis_ro'@'%';"].join("\n"),
  note: "USAGE is enough for the connection count.",
};
const SQLSERVER: DbGrant = {
  engine: "SQL Server",
  sql: ["CREATE LOGIN aegis_ro WITH PASSWORD = '<password>';", "GRANT VIEW SERVER STATE TO aegis_ro;"].join("\n"),
  note: "Counting sessions needs VIEW SERVER STATE. Without it the count stays unknown.",
};

/** The grants for an engine as the box editor names it (any case); other engines only have their port checked. */
export function dbGrant(engine: unknown): DbGrant | null {
  const e = String(engine ?? "").trim();
  if (!e) return null;
  const k = e.toLowerCase().replace(/[\s_-]+/g, "");
  if (k === "postgresql" || k === "postgres") return POSTGRES;
  if (k === "oracle") return ORACLE;
  if (k === "mysql" || k === "mariadb") return MYSQL;
  if (k === "sqlserver" || k === "mssql") return SQLSERVER;
  return { engine: e, sql: null, note: `Only the port is checked for ${e}, so there is nothing to grant.` };
}
