// Lecture 10 route B: a real Apache AGE graph inside the prior PGlite PostgreSQL DB.
import { readFile, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { dirname, resolve, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const args = process.argv.slice(2);
if (args.length !== 3) throw Error('Usage: node run_age.mjs GRAPH_JSON DATABASE_DIR NEW_RESULTS_JSON');
if (!process.env.CASE_PGLITE_TOOL_ROOT) throw Error('CASE_PGLITE_TOOL_ROOT must name the existing tool installation');
const require = createRequire(resolve(process.env.CASE_PGLITE_TOOL_ROOT, 'package.json'));
const { PGlite } = require('@electric-sql/pglite');
const { age } = require('@electric-sql/pglite-age');
const { vector } = require('@electric-sql/pglite-pgvector');
const graphBytes = await readFile(resolve(args[0]));
const source = JSON.parse(graphBytes.toString('utf8'));
const artifactHash = createHash('sha256').update(graphBytes).digest('hex');
const graphName = `civil_cases_${artifactHash.slice(0, 12)}`;
const groups = (values, key) => Map.groupBy(values, row => row[key]);
const labels = [...new Set(source.nodes.map(n => n.kind))].sort();
const types = [...new Set(source.edges.map(e => e.type))].sort();
for (const label of [...labels, ...types, graphName]) {
  if (!/^[A-Za-z_][A-Za-z0-9_]{0,62}$/.test(label)) throw Error('Invalid graph identifier');
}
const identifiers = new Set(source.nodes.map(n => n.id));
if (identifiers.size !== source.nodes.length || source.edges.some(e => !identifiers.has(e.source) || !identifiers.has(e.target))) {
  throw Error('The graph contains duplicate or dangling identifiers');
}
const pg = await PGlite.create(resolve(args[1]), { extensions: { age, vector } });
const started = performance.now();
const decode = value => {
  if (typeof value !== 'string') return value;
  try { return JSON.parse(value); } catch { return value; }
};
async function cypher(query, columns, database = pg) {
  if (query.includes('$$')) throw Error('Unexpected Cypher delimiter');
  const fields = columns.map(c => `"${c}" ag_catalog.agtype`).join(',');
  const response = await database.query(`SELECT * FROM ag_catalog.cypher('${graphName}', $$${query}$$) AS (${fields})`);
  return response.rows.map(row => Object.fromEntries(Object.entries(row).map(([k, v]) => [k, decode(v)])));
}
async function existingVectorState() {
  const present = await pg.query("SELECT to_regclass('civil_case_lab.case_embeddings') IS NOT NULL AS present");
  return present.rows[0].present
    ? (await pg.query('SELECT model, count(*)::integer AS vectors FROM civil_case_lab.case_embeddings GROUP BY model ORDER BY model')).rows
    : [];
}
try {
  await pg.exec("CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS age; LOAD 'age'; SET search_path = ag_catalog, public;");
  const oldVectors = await existingVectorState();
  const extensions = (await pg.query("SELECT extname,extversion FROM pg_extension WHERE extname IN ('age','vector') ORDER BY extname")).rows;
  const version = (await pg.query('SELECT version() AS version')).rows[0].version;
  await pg.exec(`CREATE SCHEMA IF NOT EXISTS civil_kg;
    CREATE TABLE IF NOT EXISTS civil_kg.imports (
      graph_name text PRIMARY KEY, artifact_sha256 text NOT NULL, corpus_sha256 text NOT NULL,
      nodes integer NOT NULL, edges integer NOT NULL, imported_at timestamptz NOT NULL DEFAULT now()
    );`);
  const registry = await pg.query('SELECT * FROM civil_kg.imports WHERE graph_name=$1', [graphName]);
  if (registry.rows.length) {
    if (registry.rows[0].artifact_sha256 !== artifactHash) throw Error('Graph name collision');
    console.log('Using the previously committed graph', graphName);
  } else {
    await pg.transaction(async tx => {
      await tx.query('SELECT ag_catalog.create_graph($1)', [graphName]);
      const graphIds = new Map();
      await tx.exec('CREATE TEMP TABLE civil_kg_node_lookup (external_id text PRIMARY KEY, gid ag_catalog.graphid NOT NULL) ON COMMIT DROP');
      for (const [kind, nodes] of groups(source.nodes, 'kind')) {
        await tx.query('SELECT ag_catalog.create_vlabel($1,$2)', [graphName, kind]);
        for (let i = 0; i < nodes.length; i += 200) {
          // AGE labels are PostgreSQL tables with graphid defaults supplied by create_vlabel.
          const inserted = await tx.query(`INSERT INTO "${graphName}"."${kind}" (properties)
            SELECT value::text::ag_catalog.agtype FROM jsonb_array_elements($1::jsonb)
            RETURNING id::text AS gid, properties::text AS props`, [JSON.stringify(nodes.slice(i, i + 200))]);
          for (const row of inserted.rows) graphIds.set(JSON.parse(row.props).id, row.gid);
        }
        // Keep native graphid values in SQL; serializing them loses AGE's type input format.
        await tx.exec(`INSERT INTO civil_kg_node_lookup SELECT properties::text::jsonb->>'id', id FROM "${graphName}"."${kind}"`);
        console.log('Nodes', kind, nodes.length);
      }
      if (graphIds.size !== source.nodes.length) throw Error('AGE node count differs from the source');
      for (const [type, edges] of groups(source.edges, 'type')) {
        await tx.query('SELECT ag_catalog.create_elabel($1,$2)', [graphName, type]);
        for (let i = 0; i < edges.length; i += 150) {
          const batch = edges.slice(i, i + 150);
          const inserted = await tx.query(`INSERT INTO "${graphName}"."${type}" (start_id,end_id,properties)
            SELECT s.gid, t.gid, value::text::ag_catalog.agtype
            FROM jsonb_array_elements($1::jsonb)
            JOIN civil_kg_node_lookup s ON s.external_id = value->>'source'
            JOIN civil_kg_node_lookup t ON t.external_id = value->>'target'`, [JSON.stringify(batch)]);
          if (inserted.affectedRows !== batch.length) throw Error('Missing native graphid while writing relationships');
        }
        console.log('Edges', type, edges.length);
      }
      await tx.query('INSERT INTO civil_kg.imports (graph_name,artifact_sha256,corpus_sha256,nodes,edges) VALUES ($1,$2,$3,$4,$5)',
        [graphName, artifactHash, source.corpus_sha256, source.nodes.length, source.edges.length]);
    });
  }
  const queries = JSON.parse(await readFile(join(dirname(fileURLToPath(import.meta.url)), 'queries.json'), 'utf8'));
  const results = [];
  for (const query of queries) {
    const before = performance.now();
    const rows = await cypher(query.cypher, query.columns);
    if (!rows.length) throw Error(`Query ${query.id} returned no rows`);
    results.push({ ...query, duration_ms: Math.round(performance.now() - before), rows });
    console.log('Cypher', query.id, rows.length, 'rows');
  }
  const actualNodes = (await cypher('MATCH (n) RETURN count(n)', ['count']))[0].count;
  const actualEdges = (await cypher('MATCH ()-[r]->() RETURN count(r)', ['count']))[0].count;
  if (actualNodes !== source.nodes.length || actualEdges !== source.edges.length) throw Error('Cypher graph counts differ from exported counts');
  const afterVectors = await existingVectorState();
  if (JSON.stringify(oldVectors) !== JSON.stringify(afterVectors)) throw Error('The previous vector table changed');
  const payload = { graph_name: graphName, artifact_sha256: artifactHash, corpus_sha256: source.corpus_sha256,
    postgres: version, extensions, nodes: actualNodes, edges: actualEdges,
    previous_vectors_before: oldVectors, previous_vectors_after: afterVectors,
    total_ms: Math.round(performance.now() - started), queries: results,
    storage_note: 'Local PGlite PostgreSQL; AGE native label tables loaded transactionally and queried using real ag_catalog.cypher(). Railway production has not been modified.' };
  await writeFile(resolve(args[2]), JSON.stringify(payload, null, 2) + '\n', { encoding: 'utf8', flag: 'wx' });
  console.log('Verified graph and saved queries:', resolve(args[2]));
} catch (error) {
  console.error('AGE import/query failed:', error.message);
  process.exitCode = 1;
} finally {
  await pg.close();
}
