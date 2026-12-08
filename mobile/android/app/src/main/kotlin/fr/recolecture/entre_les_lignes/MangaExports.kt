package fr.recolecture.entre_les_lignes

import android.content.Context
import android.net.Uri
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import org.json.JSONArray

object MangaExports {
    @Synchronized fun read(context: Context, selected: Uri? = null): Map<String, Any?> {
        val prefs = context.getSharedPreferences("mangatime", Context.MODE_PRIVATE)
        var error:String? = null
        val last = prefs.getLong("checked",0)
        val folder = selected ?: prefs.getString("folder",null)?.let(Uri::parse)
        if(folder != null && (selected != null || System.currentTimeMillis()-last !in 0L until 3600000L)) {
            try {
                val children=DocumentsContract.buildChildDocumentsUriUsingTree(folder,DocumentsContract.getTreeDocumentId(folder))
                var newest:String?=null
                var latestName=""
                context.contentResolver.query(children,arrayOf(Document.COLUMN_DOCUMENT_ID,Document.COLUMN_DISPLAY_NAME),null,null,null)?.use { c ->
                    while(c.moveToNext()) {
                        val name=c.getString(1) ?: continue
                        if(Regex("""mangatime-\d{8}-\d{6}.*\.json""",RegexOption.IGNORE_CASE).matches(name) && name>latestName) {
                            newest=c.getString(0); latestName=name
                        }
                    }
                }
                val id=newest ?: error("Aucun export MangaTime daté dans ce dossier.")
                val uri=DocumentsContract.buildDocumentUriUsingTree(folder,id)
                val raw=context.contentResolver.openInputStream(uri)?.bufferedReader()?.use { it.readText() } ?: error("Export illisible.")
                val rows=JSONArray(raw.removePrefix("\uFEFF"))
                for(i in 0 until rows.length()) {
                    val row=rows.getJSONObject(i)
                    require(row.getString("titre").isNotBlank() && row.getString("statut").isNotBlank())
                }
                check(prefs.edit().putString("data",rows.toString()).putString("folder",folder.toString()).putString("file",latestName).putLong("checked",System.currentTimeMillis()).commit())
            } catch(e:Exception) { error="Synchronisation impossible. Vérifie le dossier et le dernier export MangaTime." }
        }
        return mapOf("data" to prefs.getString("data",null),"file" to prefs.getString("file",null),"checked" to prefs.getLong("checked",0),"error" to error)
    }
}
