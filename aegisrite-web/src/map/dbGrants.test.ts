import { describe, expect, it } from "vitest";
import { dbGrant } from "./dbGrants";

describe("the monitoring user grants", () => {
  it("has the exact statements for each engine", () => {
    expect(dbGrant("PostgreSQL")?.sql).toBe(
      "CREATE ROLE aegis_ro LOGIN PASSWORD '<password>';\nGRANT pg_monitor TO aegis_ro;\nGRANT CONNECT ON DATABASE <database> TO aegis_ro;",
    );
    expect(dbGrant("Oracle")?.sql).toBe(
      `CREATE USER aegis_ro IDENTIFIED BY "<password>";\nGRANT CREATE SESSION TO aegis_ro;\nGRANT SELECT ON v_$session TO aegis_ro;\nGRANT SELECT ON v_$parameter TO aegis_ro;`,
    );
    expect(dbGrant("MySQL")?.sql).toBe("CREATE USER 'aegis_ro'@'%' IDENTIFIED BY '<password>';\nGRANT USAGE ON *.* TO 'aegis_ro'@'%';");
    expect(dbGrant("SQL Server")?.sql).toBe("CREATE LOGIN aegis_ro WITH PASSWORD = '<password>';\nGRANT VIEW SERVER STATE TO aegis_ro;");
  });

  it("matches the engine whatever its case, and MariaDB as MySQL", () => {
    expect(dbGrant("postgresql")?.engine).toBe("PostgreSQL");
    expect(dbGrant("MariaDB")?.sql).toBe(dbGrant("MySQL")?.sql);
  });

  it("says nothing is to be granted for Fabric and any other engine", () => {
    for (const e of ["Fabric", "Teradata"]) {
      const g = dbGrant(e);
      expect(g?.sql).toBeNull();
      expect(g?.note).toContain("Only the port is checked");
    }
  });

  it("gives nothing before an engine is chosen", () => {
    expect(dbGrant("")).toBeNull();
    expect(dbGrant(undefined)).toBeNull();
  });
});
