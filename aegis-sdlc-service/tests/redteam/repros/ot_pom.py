POM = """<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.acme</groupId><artifactId>calc</artifactId><version>1</version>
  <properties>
    <java.version>21</java.version>
  </properties>
  <build><plugins><plugin>
    <artifactId>maven-surefire-plugin</artifactId>
    <configuration>
      <reportFormat>plain</reportFormat>
    </configuration>
  </plugin></plugins></build>
</project>
"""
