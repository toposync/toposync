declare module "*.svg" {
  const content: string;
  export default content;
}

declare module "*!@fortawesome/fontawesome-free/metadata/icon-families.json" {
  const families: import("./types").FontAwesomeIconFamilies;
  export default families;
}
