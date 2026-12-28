// Suggestions d'adresses. Le script peut être inclus plusieurs fois dans une page.
document.querySelectorAll("input[data-source]:not([data-pret])").forEach((champ, rang) => {
  champ.dataset.pret = "1";
  const formulaire = champ.form, zone = champ.closest(".recherche");
  const note = zone.querySelector("[role=status]"), aide = note.textContent;
  const liste = document.createElement("ul");
  liste.className = "suggestions";
  liste.id = `suggestions-${rang}`;
  liste.role = "listbox";
  liste.hidden = true;
  champ.setAttribute("aria-controls", liste.id);
  zone.append(liste);
  let minuterie, demande = 0, actif = -1;

  const demander = async (parametres) => {
    const reponse = await fetch(`${champ.dataset.source}?${new URLSearchParams(parametres)}`, { headers: { "X-Fragment": "1" } });
    if (!reponse.ok) throw new Error(reponse.status);
    return reponse.json();
  };
  const panne = () => { fermer(); note.textContent = "Suggestions indisponibles. Écrivez l’adresse au complet."; };

  function fermer() {
    demande++;
    clearTimeout(minuterie);
    liste.hidden = true;
    champ.setAttribute("aria-expanded", "false");
    champ.removeAttribute("aria-activedescendant");
  }

  function surligner(nouveau) {
    const lignes = liste.children;
    lignes[actif]?.setAttribute("aria-selected", "false");
    actif = (nouveau + lignes.length) % lignes.length;
    lignes[actif].setAttribute("aria-selected", "true");
    lignes[actif].scrollIntoView({ block: "nearest" });
    champ.setAttribute("aria-activedescendant", lignes[actif].id);
  }

  async function proposer(parametres) {
    const numero = ++demande;
    try {
      const trouves = await demander(parametres);
      if (numero !== demande) return;
      liste.replaceChildren(...trouves.map((suggestion, i) => {
        const ligne = document.createElement("li"), detail = document.createElement("small");
        ligne.id = `${liste.id}-${i}`;
        ligne.role = "option";
        ligne.setAttribute("aria-selected", "false");
        detail.textContent = suggestion.detail;
        ligne.append(suggestion.texte, " ", detail);
        ligne.addEventListener("mousedown", (e) => e.preventDefault());
        ligne.addEventListener("click", () => choisir(suggestion));
        return ligne;
      }));
      actif = -1;
      liste.scrollTop = 0;
      liste.hidden = !trouves.length;
      champ.setAttribute("aria-expanded", String(trouves.length > 0));
      note.textContent = trouves.length ? aide : "Aucune adresse trouvée pour l’instant.";
    } catch { if (numero === demande) panne(); }
  }

  async function choisir(suggestion) {
    // Un immeuble ouvre la liste de ses appartements.
    if (suggestion.ouvrir) return proposer({ q: suggestion.texte, dans: suggestion.id });
    fermer();
    note.textContent = "Un instant…";
    try {
      const adresse = await demander({ choix: suggestion.id });
      const appartement = formulaire.elements.appartement;
      const garde = adresse.appartement || appartement.value;
      for (const [nom, valeur] of Object.entries(adresse)) formulaire.elements[nom].value = valeur;
      appartement.value = garde;
      note.textContent = "Adresse reconnue par Postes Canada.";
      if (!garde) appartement.focus();
    } catch { panne(); }
  }

  champ.addEventListener("input", () => {
    fermer();
    note.textContent = aide;
    if (champ.value.trim().length >= 5) minuterie = setTimeout(() => proposer({ q: champ.value }), 350);
  });
  champ.addEventListener("blur", fermer);
  champ.addEventListener("keydown", (e) => {
    if (liste.hidden) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      surligner(e.key === "ArrowDown" ? actif + 1 : Math.max(actif, 0) - 1);
    } else if (e.key === "Enter" && actif >= 0) {
      e.preventDefault();
      liste.children[actif].click();
    } else if (e.key === "Escape") fermer();
  });
});
