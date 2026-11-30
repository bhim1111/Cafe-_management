(() => {
  const toggle = document.getElementById("menuToggle");
  if (toggle) toggle.addEventListener("click", () => document.getElementById("sidebar").classList.toggle("open"));
})();
